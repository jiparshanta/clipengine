"""Pick a different hook for a rendered clip and re-render it (CLI `rerender` and the local `serve` page)."""
from __future__ import annotations

import json
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .util import log, write_json

_lock = threading.Lock()


def _brief(d: dict) -> dict:
    from . import compliance as K
    b = K._merge(d.get("brief") or {}, K.DEFAULTS)
    b["_path"] = d.get("brief_path")
    return b


def _find_row(d: dict, rank=None, name: str | None = None) -> dict:
    """By clip file name (clip_01_B.mp4 / clip_01_B) when given, else by rank. Variants share a rank,
    so the UI always sends the name."""
    if name:
        stem = Path(str(name)).stem
        for r in d["clips"]:
            if Path(r["path"]).stem == stem or r.get("name") == stem:
                return r
        raise KeyError(f"no clip named {name}")
    return next(r for r in d["clips"] if r["rank"] == int(rank))


def rerender(run_dir: Path, rank, title: str, name: str | None = None) -> dict:
    """Set a clip's hook. If the run burns hook titles on screen, re-render it with the same variant
    settings (captions preset, punch-ins, silence cut, context card); otherwise only the post caption and
    metadata change (no render needed)."""
    from . import compliance as K, rank as R, render as V, review as W
    from .transcribe import flat_words
    run_dir = Path(run_dir)
    with _lock:
        d = json.loads((run_dir / "scores.json").read_text())
        row = _find_row(d, rank, name)
        brief = _brief(d)
        cl = brief["clip"]
        opts = d.get("render_opts") or {"hook_overlay": cl.get("hook_overlay", True)}
        title = R.clean_title(title)
        probs = R.hook_problems(title, row["text"], d.get("title", ""), (d.get("brief", {}).get("campaign", {}).get("talent") or []))
        rr = {"hook": row.get("hook"), "ass": row.get("ass")}
        if opts.get("hook_overlay"):
            words = flat_words(json.loads(Path(row["transcript_path"]).read_text()))
            outp = Path(row["path"])
            rr = V.render(row["part_path"], row["start"], row["end"], row["layout"], d["src_width"], d["src_height"], words,
                          outp, title, cl["hook_style"], cl.get("hook_seconds"),
                          caption_overrides=row.get("caption_overrides"), punch_ins=bool(opts.get("punch_ins")),
                          captions=cl["captions_required"], hook_y=cl.get("hook_position", "auto"))
            if opts.get("silence_cut"):
                V.silence_cut(outp)
            if row.get("card") and Path(row["card"]).exists():
                from .variants import prepend
                body = outp.with_suffix(".body.mp4")
                outp.rename(body)
                prepend(Path(row["card"]), body, outp)
                body.unlink(missing_ok=True)
            V.thumbnail(outp, Path(row["thumb"]), 1.0 + (1.2 if row.get("card") else 0))
        row.update(title=title, title_source="picked", hook=rr["hook"], ass=rr["ass"], hook_warnings=probs,
                   caption=K.post_caption(brief, title))
        comp = K.check_clip(brief, {"path": row["path"], "title": title, "caption": row["caption"], "transcript": row["text"],
                                    "source_start": row["source_start"], "source_end": row["source_end"],
                                    "source_id": d.get("source_id"), "ass": rr["ass"], "plan_first": row["first"],
                                    "hook": rr["hook"]})
        comp.pop("_dhash", None)
        row["compliance"] = comp
        write_json(run_dir / "scores.json", d)
        write_json(run_dir / "compliance.json", [{"clip": Path(r["path"]).name, **r["compliance"]} for r in d["clips"]])
        (run_dir / "compliance.md").write_text(K.report_md(brief, d["clips"]))
        picks_p = run_dir / "picks.json"
        picks = json.loads(picks_p.read_text()) if picks_p.exists() else {}
        picks[Path(row["path"]).name] = title
        write_json(picks_p, picks)
        W.build(run_dir)
        log(f"{'re-rendered' if opts.get('hook_overlay') else 'updated caption of'} {Path(row['path']).name} with hook: {title}"
            + (f"  (warning: {'; '.join(probs)})" if probs else ""))
        return row


def apply_picks(run_dir: Path, picks_file: Path) -> list:
    picks = json.loads(Path(picks_file).read_text())
    d = json.loads((Path(run_dir) / "scores.json").read_text())
    by_name = {Path(r["path"]).name: r for r in d["clips"]}
    done = []
    for name, title in picks.items():
        r = by_name.get(name)
        if r and title and title != r["title"]:
            done.append(rerender(run_dir, r["rank"], title, name=name))
    return done


def serve(run_dir: Path, port: int = 8765):
    """Local-only review server (127.0.0.1): static files + POST /api/pick {rank, title}."""
    run_dir = Path(run_dir).resolve()

    class H(SimpleHTTPRequestHandler):
        def __init__(self, *a, **k):
            super().__init__(*a, directory=str(run_dir), **k)

        def log_message(self, *a):
            pass

        def end_headers(self):
            self.send_header("Cache-Control", "no-store")
            super().end_headers()

        def do_POST(self):
            if self.path != "/api/pick":
                self.send_error(404)
                return
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                row = rerender(run_dir, body.get("rank"), str(body["title"]), name=body.get("name"))
                out = json.dumps({"ok": True, "title": row["title"], "status": row["compliance"]["status"],
                                  "warnings": row.get("hook_warnings", [])}).encode()
                self.send_response(200)
            except Exception as e:
                out = json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"}).encode()
                self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    srv = ThreadingHTTPServer(("127.0.0.1", port), H)
    print(f"ClipEngine review: http://127.0.0.1:{port}/review.html   (Ctrl+C to stop; local only)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
