"""Local-only ClipEngine browser UI (127.0.0.1). Posting happens only from the posting hub (/hub), through the
platforms' official APIs, for accounts you connected yourself; see clipengine/hub and docs/PUBLISHING.md."""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

from .util import OUT, REPO

HOST = "127.0.0.1"
DEFAULT_PORT = 8765
STATIC = Path(__file__).resolve().parent / "webui_static"
MAX_POST = 1_000_000
MAX_TAKE_POST = 8_000_000  # a recorded voice take (base64 audio) is bigger than other requests
MAX_UPLOAD_POST = 82_000_000  # editor upload (a 60 MB video as base64)
EDITOR_FILES = {"/editor": "editor.html", "/editor.html": "editor.html", "/editor.js": "editor.js",
                "/editor.css": "editor.css"}
CAPTION_PRESETS = ("hormozi", "default", "pill", "lime", "oneword", "cine", "clean")
RUN_FLAGS = {"hook_overlay": "--hook-overlay", "punch_ins": "--punch-ins", "silence_cut": "--silence-cut",
             "variants": "--variants"}
_RUN = re.compile(r"^/runs/([^/]+)(/.*)?$")
HUB_PAGES = ("/hub", "/hub/", "/hub.js", "/hub.css")


def _under(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


def windows_path_to_wsl(source: str) -> str:
    s = source.strip().strip('"').strip("'")
    if len(s) >= 3 and s[0].isalpha() and s[1] == ":":
        return f"/mnt/{s[0].lower()}/{s[2:].replace(chr(92), '/').lstrip('/')}"
    return s.replace("\\", "/")


def list_briefs(briefs: Path) -> list[dict]:
    rows = []
    if not briefs.is_dir():
        return rows
    for p in sorted(briefs.glob("*.yaml")) + sorted(briefs.glob("*.yml")):
        name = None
        try:
            for line in p.read_text(encoding="utf-8", errors="replace").splitlines()[:40]:
                if line.strip().startswith("name:"):
                    name = line.split(":", 1)[1].strip().strip('"').strip("'")
                    if name:
                        break
        except OSError:
            pass
        info = {}
        try:
            import yaml
            y = yaml.safe_load(p.read_text(encoding="utf-8", errors="replace")) or {}
            c, po = y.get("campaign") or {}, y.get("post") or {}
            info = {"brand": c.get("brand") or "", "talent": list(c.get("talent") or []),
                    "tags": list(po.get("required_mentions") or []) + list(po.get("required_hashtags") or [])}
        except Exception:
            pass
        rows.append({"id": p.name, "name": name or p.stem, **info})
    return rows


def list_runs(out: Path) -> list[dict]:
    rows = []
    if not out.is_dir():
        return rows
    for d in out.iterdir():
        if not d.is_dir():
            continue
        scores = d / "scores.json"
        title, campaign, created, n, status = d.name, "", "", 0, ""
        mtime = d.stat().st_mtime
        if scores.exists():
            try:
                data = json.loads(scores.read_text(encoding="utf-8"))
                title = data.get("title") or title
                campaign = data.get("campaign") or ""
                created = data.get("created") or ""
                clips = data.get("clips") or []
                n = len(clips)
                st = [c.get("compliance", {}).get("status") for c in clips]
                status = "FAIL" if "FAIL" in st else ("WARN" if "WARN" in st else ("PASS" if st else ""))
                if created:
                    try:
                        mtime = time.mktime(time.strptime(created[:19], "%Y-%m-%dT%H:%M:%S"))
                    except ValueError:
                        pass
            except (OSError, json.JSONDecodeError, TypeError):
                pass
        rows.append({
            "id": d.name, "title": title, "campaign": campaign, "created": created,
            "clips": n, "status": status, "mtime": mtime,
            "review": f"/runs/{d.name}/review.html" if (d / "review.html").exists() else None,
        })
    rows.sort(key=lambda r: r["mtime"], reverse=True)
    for r in rows:
        r.pop("mtime", None)
    return rows


def _run_from_referer(value: str | None, out: Path) -> Path | None:
    if not value:
        return None
    path = unquote(urlparse(value).path or "")
    m = _RUN.match(path)
    if not m:
        return None
    return _safe_run(m.group(1), out)


def _safe_run(name: str, out: Path) -> Path | None:
    if not name or name in (".", "..") or "/" in name or "\\" in name:
        return None
    d = (out / name).resolve()
    if d.is_dir() and _under(d, out):
        return d
    return None


def _detect_run(log: str, out: Path) -> Path | None:
    found = None
    for line in log.splitlines():
        s = line.strip()
        if " -> " in s:
            s = s.rsplit(" -> ", 1)[-1].strip()
        if s.startswith("review page:"):
            s = str(Path(s.split(":", 1)[1].strip()).parent)
        p = Path(s)
        if p.is_absolute() and _under(p, out):
            found = p if p.is_dir() else p.parent
    return found


class Job:
    def __init__(self, repo: Path, launcher: Path, out: Path):
        self.repo, self.launcher, self.out = repo, launcher, out
        self.lock = threading.Lock()
        self.state = "idle"
        self.log = ""
        self.run_id = None
        self.error = None
        self.exit_code = None
        self.proc: subprocess.Popen | None = None

    def snapshot(self) -> dict:
        with self.lock:
            return {"state": self.state, "log": self.log, "run_id": self.run_id,
                    "error": self.error, "exit_code": self.exit_code}

    def start(self, source: str, brief: Path, n: int | None, flags: list[str] | None = None,
              caption: str | None = None) -> str | None:
        with self.lock:
            if self.state == "running":
                return "A job is already running"
            cmd = [str(self.launcher), "run", source, "--brief", str(brief), "--no-chat"]
            if n is not None:
                cmd += ["-n", str(n)]
            cmd += [f for f in (flags or []) if f in RUN_FLAGS.values()]
            cmd += ["--caption-preset", caption if caption in CAPTION_PRESETS else "hormozi"]
            env = os.environ.copy()
            env["PYTHONUNBUFFERED"] = "1"
            try:
                self.proc = subprocess.Popen(
                    cmd, cwd=str(self.repo), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, bufsize=1, env=env, start_new_session=True,
                )
            except OSError as e:
                return f"could not start clipengine: {e}"
            self.state, self.log, self.run_id, self.error, self.exit_code = "running", "", None, None, None
        threading.Thread(target=self._pump, daemon=True).start()
        return None

    def cancel(self) -> None:
        with self.lock:
            proc = self.proc
        if not proc or proc.poll() is not None:
            return
        try:
            os.killpg(proc.pid, 15)
        except (OSError, ProcessLookupError):
            proc.terminate()

    def _pump(self) -> None:
        proc = self.proc
        assert proc and proc.stdout
        chunks: list[str] = []
        try:
            for line in proc.stdout:
                chunks.append(line)
                with self.lock:
                    self.log = "".join(chunks)
        except OSError:
            pass
        code = proc.wait()
        log = "".join(chunks)
        run = _detect_run(log, self.out)
        with self.lock:
            self.log = log
            self.exit_code = code
            self.proc = None
            if code == 0:
                self.state = "ok"
                self.run_id = run.name if run else None
                self.error = None
            else:
                self.state = "error"
                self.error = f"clipengine exited with code {code}"


def make_server(port: int = DEFAULT_PORT, repo: Path | None = None, briefs: Path | None = None,
                out: Path | None = None, launcher: Path | None = None, static: Path | None = None,
                host: str = HOST, ledger_db: Path | None = None) -> ThreadingHTTPServer:
    if host != "127.0.0.1":
        raise ValueError("ClipEngine UI binds to 127.0.0.1 only")
    repo = Path(repo or REPO)
    briefs = Path(briefs or (repo / "briefs"))
    out = Path(out or OUT)
    launcher = Path(launcher or (repo / "bin" / "clipengine"))
    static = Path(static or STATIC)
    job = Job(repo, launcher, out)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _hdr(self, status: int, ctype: str, length: int, extra: list[tuple[str, str]] | None = None):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(length))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in extra or []:
                self.send_header(k, v)
            self.end_headers()

        def _json(self, status: int, obj: dict | list):
            raw = json.dumps(obj).encode()
            self._hdr(status, "application/json; charset=utf-8", len(raw))
            self.wfile.write(raw)

        def _err(self, status: int, msg: str):
            self._json(status, {"ok": False, "error": msg})

        def _file(self, path: Path, ctype: str | None = None):
            if not path.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            ctype = ctype or (mimetypes.guess_type(str(path))[0] or "application/octet-stream")
            size = path.stat().st_size
            start, end = 0, size - 1
            status = 200
            rng = self.headers.get("Range")
            if rng and rng.startswith("bytes=") and size:
                part = rng[6:].split("-", 1)
                try:
                    if part[0]:
                        start = int(part[0])
                    if len(part) > 1 and part[1]:
                        end = int(part[1])
                except ValueError:
                    start, end = 0, size - 1
                end = min(end, size - 1)
                if start > end or start < 0:
                    self._hdr(416, ctype, 0, [("Content-Range", f"bytes */{size}")])
                    return
                status = 206
            length = end - start + 1
            extra = [("Accept-Ranges", "bytes")]
            if status == 206:
                extra.append(("Content-Range", f"bytes {start}-{end}/{size}"))
            self._hdr(status, ctype, length, extra)
            with path.open("rb") as f:
                f.seek(start)
                left = length
                while left:
                    chunk = f.read(min(65536, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)

        def _hub(self, path: str) -> bool:
            return path in HUB_PAGES or path.startswith("/api/hub/") or path.startswith("/hub/callback/")

        def _sniper(self, path: str) -> bool:
            return path in ("/sniper", "/sniper/", "/sniper.js", "/sniper.css") or path.startswith("/api/sniper/")

        def _sniper_call(self, method: str, path: str, body: dict | None = None):
            from .sniper import api as SA, store as ST
            port = self.server.server_address[1]
            if not SA.host_ok(self.headers, port):
                return self.send_error(HTTPStatus.FORBIDDEN)
            if method == "GET" and path in SA.PAGES:
                f = SA.PAGES[path]
                return self._file(static / f, {"html": "text/html; charset=utf-8", "js": "text/javascript; charset=utf-8",
                                               "css": "text/css; charset=utf-8"}[f.rsplit(".", 1)[1]])
            if method == "POST":
                bad = SA.post_ok(self.headers, port)
                if bad:
                    return self._err(403, bad)
            con = ST.connect()
            try:
                if method == "GET":
                    status, obj = SA.get(con, path, out, lambda n: _safe_run(n, out), briefs)
                else:
                    status, obj = SA.post(con, path, body or {}, briefs)
            except Exception as e:
                status, obj = 500, {"ok": False, "error": f"{type(e).__name__}: {e}"[:400]}
            finally:
                con.close()
            return self._json(status, obj)

        def do_GET(self):
            u = urlparse(self.path)
            path = unquote(u.path)
            if self._sniper(path):
                return self._sniper_call("GET", path)
            if self._hub(path):
                from .hub import api as HA
                port = self.server.server_address[1]
                if not HA.host_ok(self.headers, port):
                    return self.send_error(HTTPStatus.FORBIDDEN)
                if path in HA.PAGES:
                    f = HA.PAGES[path]
                    return self._file(static / f, {"html": "text/html; charset=utf-8",
                                                   "js": "text/javascript; charset=utf-8",
                                                   "css": "text/css; charset=utf-8"}[f.rsplit(".", 1)[1]])
                from urllib.parse import parse_qs
                status, ctype, raw = HA.get(path, parse_qs(u.query), port, out, lambda n: _safe_run(n, out))
                self._hdr(status, ctype, len(raw))
                return self.wfile.write(raw)
            if path in ("/", "/index.html"):
                return self._file(static / "index.html", "text/html; charset=utf-8")
            if path in EDITOR_FILES:
                f = EDITOR_FILES[path]
                ctype = {"html": "text/html; charset=utf-8", "js": "text/javascript; charset=utf-8",
                         "css": "text/css; charset=utf-8"}[f.rsplit(".", 1)[1]]
                return self._file(static / f, ctype)
            if path.startswith("/fonts/"):
                from .util import FONTS
                name = path[len("/fonts/"):]
                if not re.fullmatch(r"[A-Za-z0-9_.-]+\.(ttf|otf)", name):
                    return self.send_error(HTTPStatus.NOT_FOUND)
                return self._file(FONTS / name, "font/ttf" if name.endswith(".ttf") else "font/otf")
            if path.startswith("/api/editor/"):
                from urllib.parse import parse_qs
                from . import editor_api as EA
                q = parse_qs(u.query)
                status, obj = EA.get(path, q, _safe_run((q.get("run") or [""])[0], out))
                return self._json(status, obj)
            if path == "/api/briefs":
                return self._json(200, {"ok": True, "briefs": list_briefs(briefs)})
            if path == "/api/runs":
                return self._json(200, {"ok": True, "runs": list_runs(out)})
            if path == "/api/job":
                return self._json(200, {"ok": True, **job.snapshot()})
            if path == "/api/llm":
                from . import rank as R
                rm, w1 = R.resolve_model(os.environ.get("CLIPENGINE_LLM"), R.RANK_PREFS)
                hm, w2 = R.resolve_model(os.environ.get("CLIPENGINE_HOOK_LLM"), R.HOOK_PREFS)
                return self._json(200, {"ok": True, "rank_model": rm, "hook_model": hm, "warning": w1 or w2,
                                        "models": R.ollama_models() or []})
            if path == "/api/clip/versions":
                from urllib.parse import parse_qs
                from . import clipedit as CE
                q = parse_qs(u.query)
                run = _safe_run((q.get("run") or [""])[0], out)
                if not run:
                    return self._err(400, "unknown run")
                try:
                    return self._json(200, CE.versions(run, (q.get("clip") or [""])[0]))
                except KeyError as e:
                    return self._err(404, str(e).strip("'\""))
            if path == "/api/learning":
                from . import bandit as B, ledger as L
                con = L.connect(ledger_db)
                try:
                    rows = L.latest(con, posted_only=False)[:300]
                    return self._json(200, {"ok": True, "summary": L.summary(con), "clips": rows,
                                            "beliefs": B.beliefs(rows=L.latest(con)), "next": B.suggest(con)})
                finally:
                    con.close()
            if path == "/api/scout":
                from urllib.parse import parse_qs
                from . import ledger as L, scout as S
                plat = (parse_qs(u.query).get("platform") or [None])[0] or None
                con = L.connect(ledger_db)
                try:
                    return self._json(200, {"ok": True, "campaigns": S.rank(S.load(), plat, con)[:50]})
                finally:
                    con.close()
            m = _RUN.match(path)
            if m:
                run = _safe_run(m.group(1), out)
                if not run:
                    return self.send_error(HTTPStatus.NOT_FOUND)
                rel = (m.group(2) or "/review.html").lstrip("/")
                if not rel or rel.endswith("/"):
                    rel = (rel + "review.html") if rel else "review.html"
                target = (run / rel).resolve()
                if rel == "review.html" and target.is_file() and (run / "scores.json").exists() \
                        and b"openEditor" not in target.read_bytes():
                    try:  # pages made before the video editor existed get its button on the next visit
                        from .review import build as build_review
                        build_review(run)
                    except Exception:
                        pass
                if not _under(target, run) or not target.is_file():
                    return self.send_error(HTTPStatus.NOT_FOUND)
                return self._file(target)
            self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self):
            u = urlparse(self.path)
            path = unquote(u.path)
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            limit = {"/api/clip/take": MAX_TAKE_POST, "/api/editor/upload": MAX_UPLOAD_POST}.get(
                path, 4 * MAX_POST if path.startswith("/api/editor/") else MAX_POST)
            if length > limit:
                return self._err(413, "body too large")
            raw = self.rfile.read(length) if length else b"{}"
            try:
                body = json.loads(raw or b"{}")
                if not isinstance(body, dict):
                    raise ValueError("expected an object")
            except (json.JSONDecodeError, ValueError) as e:
                return self._err(400, f"invalid JSON: {e}")

            if path.startswith("/api/sniper/"):
                return self._sniper_call("POST", path, body)

            if path.startswith("/api/hub/"):
                from .hub import api as HA
                port = self.server.server_address[1]
                bad = None if HA.host_ok(self.headers, port) else "wrong host"
                bad = bad or HA.post_ok(self.headers, port)
                if bad:
                    return self._err(403, bad)
                status, obj = HA.post(path, body, port, out, lambda n: _safe_run(n, out))
                return self._json(status, obj)

            if path.startswith("/api/editor/"):
                from . import editor_api as EA
                run = _safe_run(str(body.get("run") or ""), out)
                try:
                    status, obj = EA.post(path, body, run)
                except Exception as e:
                    status, obj = 500, {"ok": False, "error": f"{type(e).__name__}: {e}"[:400]}
                return self._json(status, obj)

            if path == "/api/run":
                source = windows_path_to_wsl(str(body.get("source") or ""))
                brief_name = Path(str(body.get("brief") or "")).name
                if not source:
                    return self._err(400, "paste a video URL or a local file path")
                if not brief_name or brief_name != (body.get("brief") or ""):
                    return self._err(400, "pick a campaign brief")
                brief = (briefs / brief_name).resolve()
                if not brief.is_file() or not _under(brief, briefs):
                    return self._err(400, "unknown brief")
                n = body.get("n")
                if n in ("", None):
                    n = None
                else:
                    try:
                        n = int(n)
                    except (TypeError, ValueError):
                        return self._err(400, "number of clips must be a whole number")
                    if n < 1 or n > 30:
                        return self._err(400, "number of clips must be between 1 and 30")
                flags = [f for k, f in RUN_FLAGS.items() if body.get(k) is True]
                from .sniper.watch import RUNNER as SNIPER
                if SNIPER.busy():
                    return self._err(409, "The campaign sniper is clipping a new source video right now; this run "
                                          "can start once it finishes (see /sniper).")
                err = job.start(source, brief, n, flags, str(body.get("caption") or "hormozi"))
                if err:
                    return self._err(409 if "already running" in err else 500, err)
                return self._json(200, {"ok": True, **job.snapshot()})

            if path in ("/api/clip/edit", "/api/clip/undo"):
                from . import clipedit as CE
                run = _safe_run(str(body.get("run") or ""), out) or _run_from_referer(self.headers.get("Referer"), out)
                if not run:
                    return self._err(400, "open a run first")
                clip = str(body.get("clip") or "")
                try:
                    if path == "/api/clip/undo":
                        v = body.get("v")
                        res = CE.select(run, clip, int(v) if v not in (None, "") else None)
                    else:
                        msg = str(body.get("message") or "").strip()[:500]
                        if not msg:
                            return self._err(400, "type what to change")
                        from . import rank as R
                        model, _ = R.resolve_model(os.environ.get("CLIPENGINE_LLM"), R.RANK_PREFS)
                        res = CE.apply(run, clip, msg, model)
                except (KeyError, ValueError) as e:
                    return self._json(200, {"ok": False, "reply": str(e).strip("'\"")})
                except Exception as e:
                    return self._json(500, {"ok": False, "reply": f"render failed: {type(e).__name__}: {e}"[:300]})
                if res.get("path"):
                    res["url"] = f"/runs/{run.name}/clips/{Path(res['path']).name}"
                    res.pop("path")
                return self._json(200, res)

            if path == "/api/clip/take":
                import base64
                import re as _re
                from . import take as TK
                run = _safe_run(str(body.get("run") or ""), out) or _run_from_referer(self.headers.get("Referer"), out)
                if not run:
                    return self._err(400, "open a run first")
                clip = str(body.get("clip") or "")
                mode = str(body.get("mode") or "pre")
                if not _re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", clip) or mode not in TK.MODES:
                    return self._err(400, "bad clip or mode")
                ext = str(body.get("ext") or "webm").lower()
                if ext not in ("webm", "ogg", "wav", "m4a", "mp3", "mp4"):
                    return self._err(400, "unsupported audio type")
                try:
                    audio = base64.b64decode(str(body.get("audio") or ""), validate=True)
                except Exception:
                    return self._err(400, "audio must be base64")
                if len(audio) < 1000:
                    return self._err(400, "the recording is empty; try again")
                tdir = run / "takes"
                tdir.mkdir(exist_ok=True)
                src = tdir / f"upload_{clip}.{ext}"
                src.write_bytes(audio)
                text = str(body.get("text") or "").strip()[:200] or None
                try:
                    info = TK.apply_to_run(run, clip, src, mode, text)
                    from . import clipedit as CE
                    vs = CE.versions(run, clip)
                except (KeyError, ValueError) as e:
                    return self._json(200, {"ok": False, "reply": str(e).strip("'\"")})
                except Exception as e:
                    return self._json(500, {"ok": False, "reply": f"mixing failed: {type(e).__name__}: {e}"[:300]})
                reply = f"Added your {info['take_seconds']:.0f}s take ({mode})."
                if info.get("warning"):
                    reply += " " + info["warning"]
                return self._json(200, {"ok": True, "reply": reply, "versions": vs["versions"],
                                        "url": f"/runs/{run.name}/clips/{Path(info['path']).name}"})

            if path.startswith("/api/ledger/") or path == "/api/scout/import":
                from . import ledger as L, scout as S
                con = L.connect(ledger_db)
                try:
                    if path == "/api/ledger/post":
                        url = str(body.get("url") or "").strip()
                        if not re.match(r"^https?://", url):
                            return self._err(400, "paste the post's full URL")
                        cid = L.log_post(con, str(body.get("clip") or ""), url, body.get("platform") or None)
                        return self._json(200, {"ok": True, "id": cid})
                    if path == "/api/ledger/stat":
                        r = L.find_clip(con, str(body.get("clip") or ""))
                        if not r:
                            return self._err(404, "no clip in the ledger matches that")
                        L.add_result(con, r["id"], body.get("views"), body.get("watch_pct"), body.get("likes"),
                                     None, None, body.get("payout"), "manual")
                        return self._json(200, {"ok": True})
                    if path == "/api/ledger/import":
                        return self._json(200, {"ok": True, **L.import_csv(con, str(body.get("csv") or ""))})
                    if path == "/api/scout/import":
                        camps = S.from_csv(str(body.get("csv") or ""))
                        old = {c.name: c for c in S.load()}
                        old.update({c.name: c for c in camps})
                        S.save(list(old.values()))
                        return self._json(200, {"ok": True, "imported": len(camps)})
                except (KeyError, ValueError) as e:
                    return self._err(400, str(e).strip("'\""))
                finally:
                    con.close()
                return self.send_error(HTTPStatus.NOT_FOUND)

            if path == "/api/cancel":
                job.cancel()
                return self._json(200, {"ok": True, **job.snapshot()})

            if path == "/api/pick":
                run = _safe_run(str(body.get("run") or ""), out) if body.get("run") else None
                run = run or _run_from_referer(self.headers.get("Referer"), out)
                if not run:
                    return self._err(400, "open a run's review page first")
                try:
                    from .edit import rerender
                    row = rerender(run, body.get("rank"), str(body["title"]), name=body.get("name"))
                    return self._json(200, {"ok": True, "title": row["title"],
                                            "status": row["compliance"]["status"],
                                            "warnings": row.get("hook_warnings", [])})
                except Exception as e:
                    return self._err(500, f"{type(e).__name__}: {e}")

            self.send_error(HTTPStatus.NOT_FOUND)

    srv = ThreadingHTTPServer((host, port), Handler)
    srv.job = job
    return srv


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="clipengine-ui", description="Local ClipEngine browser app (127.0.0.1 only)")
    p.add_argument("--port", type=int, default=int(os.environ.get("CLIPENGINE_UI_PORT") or DEFAULT_PORT))
    a = p.parse_args(argv)
    try:
        srv = make_server(a.port)
    except OSError as e:
        print(f"Port {a.port} is already in use. If ClipEngine is already open, go to http://127.0.0.1:{a.port}",
              file=sys.stderr)
        print(e, file=sys.stderr)
        return 1
    print(f"ClipEngine: http://127.0.0.1:{a.port}    (Ctrl+C to stop; local only)")
    try:  # posts that are due in the posting hub go out while the app is open
        from .hub import queue as HQ
        HQ.start_worker()
    except Exception as e:
        print(f"posting hub worker not started: {e}", file=sys.stderr)
    try:  # the campaign sniper checks its sources and starts runs while the app is open
        from .sniper import watch as SW
        SW.start_worker(other_busy=lambda: srv.job.snapshot()["state"] == "running")
    except Exception as e:
        print(f"campaign sniper not started: {e}", file=sys.stderr)
    sys.stdout.flush()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        srv.shutdown()
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
